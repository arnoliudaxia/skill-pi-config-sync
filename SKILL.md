---
name: pi-config-sync
description: 安全审查与同步 Pi 配置。用户要求同步 Pi 配置时走 WebDAV 计划流程（七个固定文件 + prompts/ 目录递归同步），细粒度差异逐块决策，写入前必须明确确认。不同步 MCP 配置/目录，也不同步或安装 Skills。
compatibility: Python 3.10+；配置同步需要 HTTPS WebDAV。
---

# Pi 配置同步

按**计划优先、细粒度差异决策、显式确认、并发校验**同步七个固定配置文件与 `prompts/` 目录。本 skill 只负责文件同步，不涉及 MCP 审查/部署，也不涉及 Skills 的比较、安装或发布。

计划会把差异拆成“差异块”（unit）：JSON 按最小可决策路径拆、Markdown 按行级 hunk 拆、整文件级差异单独成块，`settings.json` 的 `packages` **按包标识逐包拆**。每块都有稳定 ID，可单独决定取本地、取云端、合并或保持不变。

## WebDAV 连接信息

- URL：`https://dav.jianguoyun.com/dav/配置同步/pi/`
- 账户：`13097801374@163.com`
- 密码：不保存；每次运行由用户当次提供（可以直接发给智能体执行，见「密码传递」）

## 范围

WebDAV 双向同步只处理以下七个固定文件：

- `AGENTS.md`
- `auth.json`
- `models.json`
- `settings.json`
- `presets-plus/config.json`
- `web-search.json`
- `extensions/pi-openai-toolkit/config.json`

以及 `prompts/` 目录：递归同步该目录下的所有普通文件（相对本地根 `~/.pi/agent`，远端对应 `<base>/prompts/`）。

- **发现方式**：本地递归枚举（跳过符号链接），远端用 WebDAV `PROPFIND Depth:1` 递归枚举；两端路径取**并集**、字典序排序，追加在七个固定文件之后。远端 `prompts/` 不存在（404）视为空目录。
- **计划顺序固定**：`FILES` 原顺序 + 排序后的 `prompts/` 路径；`load_plan` 拒绝乱序、重复、越出 `prompts/` 子树的路径。
- **路径安全**：任何含 `..`、空路径段、反斜杠、控制字符、绝对路径的路径（本地或 PROPFIND 返回的 href）一律拒绝，不做静默忽略。
- **apply 并发校验**：apply 会重新发现两端 `prompts/` 文件集合；与计划不一致（新增/删除/改名）即拒绝写入，要求重新 plan。

以下均**不在本 skill 范围内**，不读取、不同步、不安装、不删除：

- `mcp.json`、`mcp-auth.json`、`mcp-catalog.md`、MCP 运行缓存（云端若仍存在旧的 `mcp-catalog.md`，忽略即可，不下载、不覆盖、不删除）。
- `skills/`、Skill 的比较/安装/发布。
- SSH 配置和其他文件。

## 同步流程（必须遵守）

1. 用户提出同步或审查请求时，直接读取 WebDAV 上的 `说明.txt`。若远程说明要求同步 `mcp-catalog.md`、MCP 或 Skills，忽略该部分（用户已明确缩减范围）；若与本 skill 的白名单文件与 `prompts/` 目录范围或安全约束存在其他冲突，停止并报告，不擅自扩大范围。
2. 运行 `plan`。它生成只含元数据的计划（哈希、ETag、差异块 ID、定位符、类型、方向），并把差异渲染成脱敏的细粒度视图。计划文件本身不含配置值（唯一例外是包差异块 ID 内的包标识）。必要时用 `--diff-out` 存完整报告、`--decisions-out` 生成决策模板（包块在模板里保持 `skip`）。
3. 把差异视图展示给用户，逐块让用户判断。初始“同步”请求**不等于**同意解决差异或写入。
4. 逐块决策：带建议的块（仅单侧存在的新增项、`auth.json` 中 `expires` 更新的条目）默认按建议执行，也可用 `--resolve` 推翻；没有建议的块必须用 `--resolve` / `--skip` / `--resolve-file` 明确决策。用户明确确认后再运行 `apply ... --yes`。
5. **`packages` 必须逐包决策**：`settings.json` 的 `packages` 按包标识成块（`settings.json:pkg:<包标识>`），每块列出标识、存在于哪一端、两端值。包块没有建议，`--decisions-out` 模板里保持 `skip`，必须由用户逐块改成 `local` / `remote` / `skip`；未显式决策的包块会阻止 apply。**禁止对 `packages` 使用整数组 `settings.json:json:/packages=local|remote|union`**（apply 会拒绝并提示按包逐项决策）。删除某个包只能通过对该包的显式决策完成；`union` 对包块无效。唯一例外是计划标注“存在重复包，整数组成块”时的整数组块。
6. apply 会重新读取白名单文件与 `prompts/` 目录（重新做一次两端发现），校验本地 SHA256、云端 SHA256、ETag，并重新计算整份差异结构；任一端变化（含 `prompts/` 下的新增/删除/改名）就停止，不写入。
7. 写入前将实际修改的本地原文件和云端原文件备份到本地 `~/.pi/agent/backups/pi-config-sync/<时间>/`；不上传新的云端备份。
8. apply 不是跨文件事务。若中途失败，必须报告已完成项目和备份目录，不能声称全部回滚。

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
python scripts/pi_sync.py plan --decisions-out decisions.json  # 生成决策模板（建议已预填；包块保持 skip，必须逐包修改）
```

确认后（两种传决策方式，可混用）：

```bash
python scripts/pi_sync.py apply /path/to/plan.json --yes \
  --resolve 'models.json:json:/openai/baseURL=local' \
  --resolve 'settings.json:pkg:npm:@scope/name=local' \
  --skip 'models.json:json:/openai/apiKey'
```

包差异块必须逐包给出决策（`--resolve 'settings.json:pkg:<包标识>=local|remote|skip'` 或 `--skip 'settings.json:pkg:<包标识>'`）；整数组 `settings.json:json:/packages` 会被拒绝。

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
- 包：`settings.json:pkg:<包标识>`，仅用于 `settings.json` 的 `packages`。包标识 = 字符串条目本身，或对象条目的 `source` 字段（精确、大小写敏感，不做前缀/相似匹配；不看 `name`）。ID 里的包标识按以下规则转义，保证它是单个无空格 token、可逆且不与 `:json:` / `:text:` / `:file` 冲突：
  - 保留字符：`A-Z a-z 0-9 - . _ ~ : / @ +`。
  - 其余字符（含空格、`=`、`%`、`#`、`?`、`&`、`<`、`>`、`^`、`|`、`*`、`!`、`$`、引号、反斜杠、控制字符、非 ASCII）一律按 UTF-8 字节写成 `%XX`（大写十六进制）。
  - 例：`npm:@scope/name` → `settings.json:pkg:npm:@scope/name`；`https://example.com/a b` → `settings.json:pkg:https://example.com/a%20b`。
  - 转义可逆：ID 中不含 `=`，所以 `--resolve ID=choice` 的 `=` 分隔不会歧义；`--skip ID` 与 `--resolve-file` 直接使用同一个 ID。

决策语义：

- `local`：两端都取本地值；本地不存在该路径时等于删除云端该项。
- `remote`：两端都取云端值；云端不存在时等于删除本地该项。
- `union`：仅当两端都是数组时可用；按“本地在前、云端在后”去重合并。**对包差异块无效，会被拒绝。**
- `skip`：该块保持两端各自原样（差异保留）。

包差异块的决策语义（逐包，互不影响）：

- `local`：两端都取本地条目；本地不存在该标识 = 从云端删除该包（仅删这一个包）。
- `remote`：两端都取云端条目；云端不存在该标识 = 从本地删除该包（仅删这一个包）。
- `skip`：两端各自保留原样。
- `union`：无效，apply 以清晰错误拒绝。
- 包块没有 `auto` / 建议 / 预填决策；删除或安装某个包只能通过对该包的显式决策完成。
- 未显式决策的包块会阻止 apply，并列出需要决策的 ID。
- 顺序：各端保留自己原有条目的相对顺序；某端新增的条目按来源端数组顺序追加到末尾。

块的粒度保证：不会出现父子重叠。当两端在同一位置结构不同（例如一边是对象、一边是字符串）时，该位置整体成块，由用户一次决定。文件内各块互相独立；任意组合都能算出确定结果。

WebDAV 地址与账户写在本 skill 中；密码**不保存**，每次运行前必须由用户当次提供。

## 密码传递

允许两种方式，二选一：

1. **用户把密码交给智能体执行**：用户在对话中发送当次密码，智能体只把它注入**本次运行进程**的 `PI_SYNC_WEBDAV_PASSWORD` 环境变量，然后执行 `plan` / `apply`。
2. **用户自己在终端执行**：用户用 `Read-Host` 等方式把密码注入自己终端的环境变量后自行运行命令；智能体只给出命令并读取脱敏输出。

方式 1 必须遵守：

- 密码只经环境变量单次注入，只作用于本次命令，命令结束即失效；不得 `export` 到持久 shell，不得跨命令、跨轮复用或缓存。若使用持久 shell，命令结束后立即 `unset` / `Remove-Item Env:`。
- 不得把密码作为命令行参数（避免进入进程参数列表与 shell 历史），例如不要放进 `curl -u`。
- 不得写入任何落盘位置：脚本文件、计划、决策文件、差异报告、日志、备份，以及记忆与笔记文件（`~/self-improving/`、`~/proactivity/` 等）都不可写。
- 不得在回复、总结、命令回显或报错转述中复述密码；工具输出里出现密码时，转述前必须删除。
- 不得主动索要密码；只有用户明确表示要提交密码时才接收。同步完成后提醒用户：密码会留在本次会话记录里，若会话会被分享或导出，建议改密码。
- 密码只用于本 skill 的白名单文件与 `prompts/` 目录 WebDAV 同步；不得用于其他服务或其他网络请求。

脚本不会从 `AGENTS.md` 回退读取密码。`PI_SYNC_WEBDAV_USER` 可选，用于覆盖 skill 中的默认账户。脚本仅允许 HTTPS，并拒绝重定向。

## 文件语义

- `AGENTS.md`：先做换行规范化，再按行级 hunk 比较；每个 hunk 是一块可独立决策的差异。若各 hunk 选择不同来源，输出统一使用 `\n` 换行；若全部取同一侧，则原样保留该侧字节。
- **固定排除（Markdown 段落）**：`EXCLUDED_MD_SECTIONS` 按文件配置标题前缀；当前为 `AGENTS.md` 的 `## Self-Improving` 与 `## Proactivity`（由对应 skill 的 setup 流程管理）。段落范围从匹配前缀的标题行起，到下一个 `#`/`##` 标题或文件末尾。排除段落**直接忽略**：不参与比较、不成差异块、不从一端传到另一端、不被覆盖或删除，两端各自保留原样。仅段落不同 → 文件视为无差异；其他位置有差异时，任何决策都不会把段落带入目标端或丢失目标端自己的段落（位置可能随合并移动）。整文件复制创建缺失端时会剔除段落；目标端已有自己的段落时拒绝整文件覆盖。计划视图会标注被排除的段落前缀（只列前缀，不含内容）。
- `presets-plus/config.json`：整文件级比较，语义相同即无差异，不同则整体成一块。
- `auth.json`：按顶层条目成块（不把同一份 token 包拆散）。两端都有且 `expires` 都是现实有效值时取较新者作为建议；缺失、相同、哨兵值或异常日期没有建议，必须用户决策。
- **固定排除（顶层键）**：`EXCLUDED_JSON_KEYS` 里的条目不参与差异计算、不进计划、不被同步覆盖，两端各自保留原值；当前为 `auth.json` 的 `kimi*`（前缀匹配）与 `openai`（精确匹配，`=openai` 写法，不含 `openai-codex` 等其他键）条目。计划视图会标出被排除的条目名（只列键名，不含值）；被排除的条目永远不需要 `--resolve`。
- **固定排除（包）**：`EXCLUDED_PACKAGES` 按文件和数组字段配置；当前只排除 `settings.json` → `packages` 中的 `npm:@companion-ai/feynman`。支持字符串及 `{ "source": "npm:@companion-ai/feynman", ... }` 对象，也识别该 source 的非空 `@版本/标签/范围` 后缀。严格按包名、大小写匹配，不把相似前缀、其他 scope、git/本地路径或 `name` 字段猜作同包。整个排除条目（含版本、资源过滤等配置）不参与比较、差异块或值展示，不从一端上传/复制到另一端，不被覆盖或删除；`local` / `remote` 只处理普通包，再保留每端自己的排除条目及其顺序，`skip` 完全保留原样。由于 WebDAV 写入整个 JSON 文件，更新普通字段时仍会重新序列化目标端已有的排除条目，而非从来源端带入。包内容不写入计划；完整文件 SHA256/ETag 仍参与并发校验，因此只修改排除条目也会使旧计划失效。
- `models.json`、`web-search.json`、`extensions/pi-openai-toolkit/config.json`：按最小路径递归成块，例如 `models.json:json:/openai/apiKey` 与 `models.json:json:/openai/models` 分别决策。
- `settings.json`：只比较五个允许字段（`defaultProvider`、`defaultModel`、`packages`、`enabledModels`、`defaultThinkingLevel`），其他字段永不参与差异也永不被改写。即使文件单边缺失也按允许字段处理，不整体复制文件；被排除包不会随文件创建带入。
  - **`packages` 逐包成块**：按包标识（字符串条目本身；对象条目取 `source`，精确、大小写敏感）逐个成块，ID 为 `settings.json:pkg:<包标识>`。两侧标识相同且 JSON 完全相同 → 不成块；标识相同但 JSON 不同 → 一块（“两端不同”）；仅一侧有 → 一块（“仅本地有”/“仅云端有”）。缺失字段、空数组和仅含排除包的数组视为相同的空普通包集合。包块无建议、无预填决策；`union` 无效；整数组 `settings.json:json:/packages=local|remote|union` 被拒绝（提示按包逐项决策）。任何一端独有的包都不会因为对别的包做决策而被连带删除或连带安装。
  - **回退整数组块**（计划视图会标注，标注文字为“存在重复包，整数组成块，local/remote 可能连带删除另一端独有包”）：某一侧存在**重复包标识**、存在无法识别标识的条目（非字符串且无字符串 `source`、空字符串）、`packages` 不是数组、或包标识疑似含凭据（`scheme://user:pass@host`，为避免把凭据写进计划）时，退回整数组块 `settings.json:json:/packages`（无建议）；只有这时整数组 ID 才有效。
  - **顺序与序列化**：各端保留自己原有条目的相对顺序，某端新增的条目追加到末尾；选择空集合时若该端原本有 `packages` 字段则写入 `[]`，原本没有则不创建。保留排除包时若决策会把该字段替换为非数组，则安全拒绝写入。排除条目尽量保留原数组索引，普通包数量变化时位置可能相应移动，但排除条目之间的顺序和全部配置不变。
  - 包标识会作为差异块 ID 出现在计划、差异报告与决策文件中（包 source 本身不是机密）；其余配置值仍不写入计划。修改脚本后应重新生成计划（`PLAN_VERSION` 已升到 8，旧计划会被拒绝）。
- **`prompts/` 目录**（`SYNC_DIRS = ("prompts",)`）：递归、两端并集；**只按文件名（存在性）同步，不比较、不展示文件内容**：
  - 两端都存在 → 视为一致，不产生差异块，两端各自保留自己的内容（内容差异永不进入计划）。
  - 仅一侧存在 → 一块整文件级差异（`<路径>:file`），带复制建议（仅本地有→建议 `update_remote` 上传；仅云端有→建议 `update_local` 下载）；apply 时把源端内容原样复制到另一端。
  - 内容仅在复制单侧缺失文件时读取，从不参与比较或展示；因此 plan 与 apply 之间 prompts 内容变化不会使计划失效（apply 只校验两端存在状态；新增/删除/改名仍会被拒绝并要求重新 plan）。
  - 动态路径同样过路径安全校验，并同样受“拒绝删除”保护：`prompts/` 下不会通过本脚本删除文件，只会新增或覆盖。

## 安全限制

- 计划文件和 apply 的输出不含配置值（唯一例外：包差异块 ID 内含包标识，这是逐包决策所必需的）；apply 从当前快照重新计算字节，绝不从计划读取值。
- 差异内容展示：JSON 差异块会展开两端值（对象逐字段、数组逐条目，超宽时多行缩进），两端同为数组时额外按条目内容比较输出「仅本地有 / 仅云端有 / 共同项」；两端同为对象时列出差异字段名。脱敏规则照常生效（脱敏后的长串仍显示指纹）。`prompts/` 与整文件级差异仍然只按文件名/成败展示，不展开内容。
- 屏幕差异视图默认脱敏：敏感键名（`key`、`apiKey`、`token`、`secret`、`password`、`credential`、`cookie`、`authorization`、`session`、`access`、`refresh`、`private*` 等）、形如令牌的字符串（≥32 位且同时含字母与数字，或 `eyJ` 开头的 JWT）、URL 中的 `user:pass@` 部分、以及 Markdown 行内“密码/token：值”赋值，都只显示 `len=` 和 SHA256 前 8 位指纹。指纹足以判断两端是否相同，但不可逆。
- 需要完全不显示值时用 `--no-values`。本 skill 不提供“显示明文密钥”的开关；如确需人工比对具体值，请用户在本地编辑器里自行对比，不要把值贴进聊天或日志。
- 不使用文件修改时间判断新旧；使用 JSON 语义、`expires`、SHA256 和远端 ETag。
- apply 必须有 `--yes`；没有用户明确确认不能调用。
- WebDAV 密码即使由用户在对话中提交，也只经环境变量单次注入：不出现在计划、决策、差异报告、日志、记忆文件或回复中；工具输出里出现密码时，转述前删除。

编辑本 skill 后，在当前 Pi 会话运行 `/reload`；首次使用前可运行其离线测试：

```bash
python -m unittest discover -s tests -v
```

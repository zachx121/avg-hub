---
name: agy-hub
description: >-
  使用 agy-hub 在多个并行运行的 Antigravity (agy) / Codex / Claude Code 对话及常驻飞书信使之间发现彼此、互发消息、拉起独立新对话，或维护 AGY Hub WebApp 右侧 Workspace 栏的项目里程碑（`agy-hub milestone`）与项目资源（`agy-hub resource`），给用户手机/桌面 PWA 发送系统级推送通知（`agy-hub notify`），以及更新 agy-hub 本身。
  注意：若当前是 Claude Code (cc) 对话，找 cc 对话或 cc 信使（Abox信使(cc)）默认先用 cc 自带的 ListAgents + SendMessage，不走本 skill；跨引擎发消息、发推送通知或维护 milestone / resource 时均使用本 skill。
  当用户要求「查一下当前在线的其他对话」「给某个对话或信使发消息 / 通知另一个对话」「拉起新对话 / 智囊团」「给我发通知 / 推一条手机通知 / 跑完提醒我」「更新 milestone / 里程碑」「把 webapp / 飞书文档 / repo / 数据目录记到右侧 resources / workspace」「更新 agy-hub」，或当前对话收到 `【来自 <标题> (<short_id>)】` 格式的跨对话来信需要回复时触发。
---

# agy-hub 多会话协作与管理

通过 `agy-hub` CLI 与本机其他在线 `agy` / `codex` / `claude`（`claude agents` 后台会话）及常驻 `Abox信使(Agy)` 协作。

## 0. Claude Code 对话协作路由

- 若当前是 **Claude Code (cc)** 对话，找其他 cc 对话或 cc 信使（`飞书信使` / `Abox信使(cc)`）→ 默认优先用 cc 自带的 `ListAgents` + `SendMessage`。
- 若是 **AGY / Codex / `Abox信使(Agy)` ↔ Claude Code** 跨引擎互通，或找 `agy` / `codex` 对话 / `Abox信使(Agy)` → 直接用下面的 `agy-hub list --json` / `agy-hub send` / `agy-hub new`。

## 1. 查看在线会话

```bash
agy-hub list --json
```

返回 JSON 数组，每条包含：
- `conversation_id` / `short_id`（8 位短 ID）
- `engine`：`agy`、`codex` 或 `claude`
- `title`（最新对话名）
- `mode`：`tmux`（AGY/Codex，通过 tmux bracketed paste 投递）、`claude-bg`（`claude agents` 后台会话，通过短连接 `claude attach` PTY 投递）或 `headless`（常驻机器人如 `Abox信使(Agy)`，通过本地 Unix Socket `inject.sock` 直接投递唤醒）
- `tmux_target` / `claude_bg_id` / `inject_socket`、`status`、`workspace`、`updated_at`

## 2. 给指定对话或信使发消息

单行短消息：
```bash
agy-hub send <target> "消息内容"
```

多行或含引号/代码的长消息（推荐 `--stdin`）：
```bash
agy-hub send <target> --stdin <<'EOF'
第一行内容
第二行内容
EOF
```

参数说明：
- `<target>`：支持完整 `conversation_id`、至少 6 位 ID 前缀、精确标题或唯一标题子串（例如 `agy-hub send Abox信使 "..."`）；若命中多个候选会拒绝发送并列出候选。
- `--wake`：当目标对话当前**离线**（已关闭窗口的 AGY/Codex 或已 stopped 的 CC）时，普通 `agy-hub send` 会明确返回 `error: "target_offline"`（附带命中的 `short_id`/`engine`/`title`）。**若用户明确指定了要给该对话发消息**，直接加 `--wake` 即可自动后台唤醒并投递；若是 Agent 自己探索性查找，则先告知用户目标离线、确认后再唤醒。
- `--raw`：原样投递内容、不包裹 `【来自 ...】` 头尾。**当需要让另一个 AGY / Codex / CC 对话执行斜杠指令（如 `/compact`、`/rename 新标题`）时必须加 `--raw`**（普通消息发过去模型自己无法调用 `/compact`）：
  ```bash
  agy-hub send <target> "/compact" --raw          # 目标在线时直接触发压缩
  agy-hub send <target> "/compact" --raw --wake   # 目标离线时自动唤醒并压缩
  ```
  注意：`--raw` 斜杠指令适用于所有 tmux / `claude-bg` 对话（AGY / Codex / CC），不适用于走 `inject.sock` 的常驻飞书信使。
- 来源署名：`agy-hub send` 会自动读取 `ANTIGRAVITY_CONVERSATION_ID` / `CODEX_THREAD_ID` / `CLAUDE_SESSION_ID` / `TMUX_PANE` 反查当前对话名，在消息头附带 `【来自 <当前标题> (<short_id>)】` 与回复命令提示。
- `--dry-run`：仅做目标解析、进程校验与屏幕输入态 / Socket 健康检查，不实际投递。

## 3. 拉起一个全新的独立对话（`agy-hub new`）

当需要把任务交给一个**真正独立的新 `agy`（或 `codex`）对话**（挂在用户的 `agy-hub` 列表里，而非当前会话内的 subagent）时使用：

```bash
agy-hub new \
  --model neon \
  --title "某某功能开发" \
  --cwd /root/workspace \
  --stdin <<'EOF'
请帮我开发 xxx ...
EOF
```

参数说明：
- `--engine agy|codex|claude`：默认 `agy`（个人 Google AI Pro 额度）；`codex` 走公司 **llmbox 企业订阅额度**；`claude` 通过 `claude --bg` 拉起原生 `claude agents` 后台会话（与终端 `claude agents` 共享）。
- **额度路由约定**：
  - 用户说「用我自己的额度 / 开一个 Neon/Carbon/Opus 对话」→ `--engine agy --model neon|neon-high|carbon|opus`
  - 用户说「基于 llmbox / 用公司额度开一个 gemini / 6.1 sol / 6.2 sol / terra 对话」→ `--engine codex --model <模型>`（支持简写 `gemini`/`llmbox-neon`→`gemini-4-neon`、`llmbox-hydrogen`→`gemini-4-hydrogen`、`6.1-sol`/`sol`→`gpt-6.1-sol`、`6.2-sol`→`gpt-6.2-sol`、`terra`→`gpt-5.6-terra`）；若需要新对话回信，在 prompt 中附上回信命令并提示带上 `--from "<标题>"`。
  - 用户说「开一个 Claude / CC 对话」→ `--engine claude --model opus|sonnet|fable`。
- `--model`：
  - `agy` 引擎：支持完整 ID（如 `gemini-4-neon-medium`、`gemini-4-carbon-high`、`claude-opus-5-5-high`）或简写 `neon` / `neon-high` / `neon-xhigh` / `carbon` / `carbon-medium` / `hydrogen` / `opus` / `opus-high` / `sonnet`。
  - `codex` 引擎：支持 llmbox 模型名（如 `gemini-4-neon`、`gemini-4-hydrogen`、`gpt-6.1-sol`、`gpt-6.2-sol`、`gpt-5.6-terra`、`gpt-5.4` 等）或简写 `gemini` / `neon` / `llmbox-neon` / `hydrogen` / `6.1-sol` / `6.2-sol` / `terra`。
  - `claude` 引擎：支持 `opus` / `sonnet` / `fable` 或完整模型名。
- `--effort`：思考深度（`low|medium|high|xhigh|max`）；`codex` 引擎未显式指定时默认 **`medium`**（覆盖各模型自身的 `low`/`high` 默认值）。
- `--title`：新会话初始化后自动重命名为该标题。
- `--cwd`：工作目录（默认当前目录；**推荐优先传已信任的 `/root/workspace`**，避免首次进入子目录触发 AGY 的「信任此文件夹」交互弹窗）。
- `--node <node_id>`：在远程节点（如 `boe-devbox`、`macbook-office`）上拉起新对话（`--cwd` 省略时用该节点默认目录）。
  - **⚠️ 拉起前先查节点可用引擎**：先执行 `agy-hub nodes` 查看目标节点在线状态与 `engines` 列表（例如 `boe-devbox` 仅装了 `codex` 未装 `agy`），**只能选用目标节点已安装的引擎**；在 `codex` 引擎下用 Gemini（`gemini-4-neon`）时保持 `--engine codex --model gemini-4-neon`，不要误切 `--engine agy`。
  - **⚠️ 跨节点回信必须带节点前缀**：在 prompt 中让对方回信时，务必写 `agy-hub send abox:<你的short_id>`（不要漏掉 `abox:` 前缀，否则对方会在自己本机查找并报 `not_found`）。
- `--council` / `--standalone`（默认独立对话）：
  - **默认不挂 `spawned_by`**（等价于 `--standalone`）：拉起的新对话直接出现在用户 AGY Hub 左侧主列表中，方便用户随时点进去直接沟通。
  - **仅当明确要拉起「智囊团 / 顾问」会话时加 `--council`**：才会写入 `spawned_by` 并收纳在当前主对话右侧 `Workspace -> COUNCIL` 栏内（默认不在左侧主列表占位）。
- 后台静默拉起（`-d`，不抢用户当前屏幕焦点），默认最多等 10 秒绑定并返回 JSON（含 `conversation_id`、`short_id`、`tmux_target`），后续可用 `agy-hub send <short_id>` 跟进。

## 4. 收到跨对话来信时的回复约定

当收到如下格式的来信时：
```text
【来自 <发信标题> (<short_id>)】
<正文>
（如需回复，请运行: agy-hub send <short_id> "<回复内容>"）
```
完成处理后，用 `agy-hub send <short_id> --stdin` 把结论回传给发信方；若不需要继续往返，避免无意义的礼貌回信以防死循环。

### 4.1 跨机器节点（Abox / Mac 等）

Abox 上的 AGY Hub 是中心节点（节点名 `abox`），Mac / BOE-Devbox 等机器以「节点」身份接入（在 WebApp 设置 -> 多端节点里生成安装命令）。跨机器时 ID 带节点前缀 `<节点>:<short_id>`：
- `agy-hub nodes`（或 `--json`）：查看所有接入节点的在线状态、可用 `engines`（如 `codex` / `agy` / `claude`）及默认目录；跨节点拉起对话前先查它，避免选到未安装的引擎。
- `agy-hub list` 末尾会列出其他节点的对话（如 `mac:3f9a12c0`）；`--json` 中带 `node` 字段。
- `agy-hub read <节点>:<short_id> [-n 10] [--tools] [--thinking] [--json]`（别名 `agy-hub tail`）：**跨节点/本机拉取任意对话的最近聊天记录、工具调用摘要与实时运行状态**（例如 `agy-hub read macbook-office:f78b4f44 -n 8 --tools`，不带前缀则优先查本机对话；单条默认截断 2000 字，传 `--max-chars 0` 看全文）。当需要核查其他容器里的对话卡在哪一步、是否已产出结论时直接用它，不必让用户手动切 WebApp。
- `agy-hub send mac:3f9a12c0 "..."`：经 Hub 转发到 Mac 本机投递；在 Mac 上给 Abox 对话发消息用 `abox:<short_id>`。不带前缀的 ID 只在本机查找。
- `agy-hub new --node mac --engine claude --title "..." "<首条消息>"`：在 Mac 上拉起新对话（`--cwd` 省略时用该节点默认目录）。
- 跨机器来信的回信提示已带前缀，**原样照抄**提示里的 `agy-hub send <节点>:<short_id>` 即可。
- 节点离线时返回 `node_offline`；远程会话在 WebApp 中暂不支持实时终端和附件。

## 5. 跨引擎项目里程碑 (`agy-hub milestone`)

用于长程/跨天项目对话的**两级项目总览**（AGY / Codex / CC 通用，跨 `/compact` 持久保留，展示在 WebApp 右侧 `Milestones` 栏；与各引擎原生的短期 `Task List` 完全独立、互不冲突）。

**组织原则**：
- 按项目主线建**一级 Milestone**（建议 3~7 条，避免平铺十几条流水账）；同一主线下的阶段/实验放入**二级 `children`**，并用 `description`/`--note` 记录日期与关键结论。
- **`description` / `--note` 支持 Markdown 渲染**：WebApp 侧边栏会用 Markdown 渲染正文（支持 `- ` 无序列表、`**加粗**`、`` `code` ``、链接）。当一条 Milestone 包含多个要点、实验指标或后续步骤时，**请用 `\n` 分行写 Markdown 无序列表（`- ...`）**，不要用分号挤成一整块纯文本。
- 带 `children` 的一级会自动聚合状态和 `done/total` 进度（WebApp 中**已完成默认折叠、进行中默认展开**，收起态仅展示标题 + `done/total` 计数）。

```bash
# 方式 1：用 --stdin 一次性写入/整理两级 JSON（最推荐）
agy-hub milestone set --stdin <<'EOF'
[
  {
    "title": "v5.3 (4B DPO) 上线 ROW 生产环境",
    "status": "done",
    "description": "- **2026-12-10**：F1 `95.06%`，ROW 3 机房全量生效"
  },
  {
    "title": "Qwen3.5-2B 模型迭代与上线 (v6.0)",
    "children": [
      {"title": "同源 SFT 训练与回测", "status": "done", "description": "- 12-10: v3.1 F1 `94.51%`"},
      {"title": "训练集 Rollout 与 DPO", "status": "done", "description": "- 12-11: v3.1 F1 `94.83%`\n- v3.0 F1 `96.21%`"},
      {"title": "部署 v6.0 与 ROW 50/50 双跑", "status": "in_progress", "description": "- 12-11: A10G vLLM `0.31.0` 实测中\n- 待推进：观察 48h 无回退后切全量"}
    ]
  }
]
EOF

# 方式 2：增量添加 / 点号路径更新（自动识别当前对话 ID，也可用 --conv <id> 指定）
agy-hub milestone add "19k 数据集冲突清洗" pending
agy-hub milestone add --parent 2 "完成 ROW 全量切流" pending --note "待双跑观察 48h"
agy-hub milestone update 2.3 done --note "12-12: 双跑无回退"

# 查看 / 清空
agy-hub milestone list
agy-hub milestone clear
```

## 6. 跨引擎项目资源 (`agy-hub resource`)

用于把与当前项目相关的关键入口沉淀到 AGY Hub 右侧 `Workspace -> RESOURCES` 栏（AGY / Codex / CC 通用，跨 `/compact` 持久保留）。**代码不做正则/关键词猜测，完全由 Agent 按下列设计思路显式指定 `group`（二级分栏）与 `tag`（短微标）**。

**分级合并与排序设计原则**：
- 右侧空间有限，**必须先按资源性质合并到二级分栏**（默认折叠，点开看紧凑列表行），不要把所有链接和路径平铺成一长串。
- **三级子级折叠（按 `tag` 自动聚合）**：WebApp 前端会自动把 `线上资源` 下带 `tag` 的条目按 `tag` 聚合成子级折叠分组（默认折叠、带计数、展开后条目不再重复显示同名 tag 徽标，保持首次出现顺序）；其他分栏当条目数 `>= 6` 且包含 `>= 2` 种不同 `tag` 时也会自动触发同样的子级折叠。因此同平台/同类条目务必使用一致的 `tag` 命名。
- **单条资源的父子分层折叠（`children` 字段）**：当某个资源下有多个需要独立索引的子入口时（最典型如：一个 WebApp 审阅台的多个子页面 `/v40`、`/st9008`，或主文档/主服务的下属子页），**不要平铺成多条同级资源**，而是收进父条目的 `children` 数组（最多嵌套 1 层）。前端会在父条目左侧显示折叠箭头 `▸`、右侧显示子项计数胶囊（默认折叠），父条目本身与每个子条目都支持独立点击打开和 `✎` 改名。
- 推荐按以下 4 个标准二级分栏归类（若项目有特殊模块，也允许自定义简洁的中文 `group` 名），并遵循各分栏内部排序范式：
  1. **`线上资源`**（`group: "线上资源"`）：一切**在线运行/调度的生产与准生产实体**——按 `tag` 聚成子级分组（`Merlin` / `TCC` / `Maxwell` / `Dorado` / `Cron` / `TensorTok` / `TCE` / `Aeolus` / `Viking` 等），同平台条目收在一组；`title` 必须写明真实服务名/配置名/因子名/规则名及关键 ID（如 `solicitation_qwen35_2b_sft_post_render (2B)`、`2B Factor: solicitation_qwen35_2b_post_render_sft (24577)`），不要只写泛称。
  2. **`WebApp`**（`group: "WebApp"`）：给人打开浏览、复核、交互的 Web 页面——写 ABox 实际访问路径（如 `https://devbox.tiktok-row.net/<user>/_a/<app>/`）或妙搭 URL，`description` 简写核心 Tab/用途。同一 WebApp 下若需独立索引多个子页面（如 `/v40`、`/st9008`），将其作为 `children` 挂在主 WebApp 条目下折叠收纳。
  3. **`文档`**（`group: "文档"`）：飞书文档/表格/Wiki/Base（`tag: "飞书"`）以及本机 `.md` / `.pdf` / `.json` 评测报告与设计文档（`tag: "MD"`）。**最新、最核心的结论报告置顶**；飞书文档保持原标题；本机文件务必写**绝对路径**（如 `/root/workspace/.../report.md`），WebApp 会自动让资源名称可直接点击在 File Browser 中打开。
  4. **`代码与数据`**（`group: "代码与数据"`）：按 **核心资产优先** 排序，推荐顺序：
     1. `tag: "数据集"` 置顶（最新 Goldenset / 最新正式训练集 / 全量测试集目录，写明版本与条数）
     2. `tag: "TOS"` / `"HDFS"`（模型权重前缀与同步目录）
     3. `tag: "Repo"`（Git 代码仓，注明关键分支与子目录）
     4. `tag: "Dir"`（本机核心实验/数据目录）
- **字段书写规范**：
  - `title`：简洁一眼能懂的名称，不塞完整 URL 或长路径；线上资源写明真实配置/服务/因子/规则名及关键 ID。**飞书文档（含 Wiki / 表格 / Base）的 `title` 统一直接使用飞书文档本身的原标题，不要重新起名或自行改写；原标题超长时保留前缀并在末尾加 `...` 截断即可**。
  - `target`：完整 URL、本机绝对路径（`/root/...`）、TOS 路径或线上服务/规则标识；HTTP 链接与本机绝对路径点击资源名称即可直接新标签打开。若提供了 `links` 数组，`target` 可留空。
  - `links`（可选）：单条资源挂多个独立跳转链接（例如同一线上服务的 ROW / EU 入口），格式为 `[{"label": "ROW", "url": "https://..."}, {"label": "EU", "url": "https://..."}]`；前端会在标题右侧将每个 `label` 渲染为蓝色带下划线的独立可点击链接（`target="_blank"`），无 `target` 时标题纯文本展示不误跳。
  - `tag`（可选）：2~8 字简短微标，用于区分同组内的具体平台或格式（如 `Merlin` / `TCC` / `Maxwell` / `Dorado` / `Cron` / `MD` / `飞书` / `数据集` / `TOS` / `Repo` / `Dir`）；同组无需区分时（如 `WebApp`）可省略。
  - `description` / `--note`（可选）：一句极简说明（用途、分支、调度时间或关键版本），不重复路径。
  - `children`（可选）：挂在父资源下的子条目数组（最多 1 层，如同一 WebApp 的多个子页面），每条支持 `title`、`target`、`links`、`tag`、`description`；自动编号为 `<父id>.<子序号>`（如 `7.1`、`7.2`），支持按 `id` 或 `target` 独立删除与重命名。

**内部平台可点击跳转 URL 拼接模板**：
能拼出浏览器直达链接的线上资源，**优先填完整 `https://...` 作为 `target`**，点击名称即可直达对应页面；若缺少关键 ID 或拼不出来，**不要瞎猜**，留纯文本标识并询问用户：
- **Merlin 推理服务 (ROW / i18n-tt)**：
  - 服务总览/部署列表：`https://ml.tiktok-row.net/deployment/serviceList/service/detail/<psm>/deploy`
  - 指定部署详情：`https://ml.tiktok-row.net/deployment/serviceList/service/detail/<psm>/deploy/<deployment_id>`
- **TCC 动态配置 (ROW)**：
  - 按配置名直达搜索：`https://cloud.tiktok-row.net/tcc/namespace/<namespace>?by_key=false&condition=name&configId=&dir_path=all_dir&env=prod&filter_empty_dir=false&filter_no_tag=false&keyword=<config_name>&order=&pn=1&region=all_region&release_operator=&release_status=&rn=10&scope=all&source=&tab=&x-global-detail-tab=i18n&x-resource-account=public&x-bc-region-id=bytedance`
- **Maxwell 风控平台 (SG / ROW)**：
  - Factor 按名称直达搜索：`https://bric-sg.tiktok-row.net/maxwell/ns/<namespace_id>/risk-defence/factors?is_mine=all&keyword=<factor_name>&pn=1&rn=10&total=1`
  - 单条 Rule 详情页：`https://bric-sg.tiktok-row.net/maxwell/ns/<namespace_id>/risk-defence/rules/<rule_id>?mode=view`
  - 同前缀规则组搜索：`https://bric-sg.tiktok-row.net/maxwell/ns/<namespace_id>/risk-defence/rules?is_mine=all&keyword=<rule_name_prefix>&pn=1&rn=10`
- **Dorado 任务 (SG)**：
  - 节点详情页：`https://dataleap-sg.tiktok-row.net/dorado/development/node/<node_token>?project=<project_id>`

```bash
# 方式 1：批量整理写入（最推荐，由 Agent 统筹分级后一次性写入；支持 links 挂多入口）
agy-hub resource set --stdin <<'EOF'
[
  {"group": "线上资源", "tag": "线上服务", "title": "[Merlin] bric.feed.report_mm_emb推理服务", "links": [{"label": "ROW", "url": "https://ml.tiktok-row.net/..."}, {"label": "EU", "url": "https://ml.tiktok-eu.net/..."}]},
  {"group": "线上资源", "tag": "Merlin",  "title": "Qwen3.5-2B v6.3 (bric.feed.qwen35_2b)", "target": "https://ml.tiktok-row.net/deployment/serviceList/service/detail/bric.feed.qwen35_2b/deploy", "description": "my2 B40 x4, DEFAULT_LORA=zp_v6_3"},
  {"group": "线上资源", "tag": "TCC",     "title": "solicitation_qwen35_2b_sft_post_render", "target": "https://cloud.tiktok-row.net/tcc/namespace/bric.algo.gce?by_key=false&condition=name&configId=&dir_path=all_dir&env=prod&filter_empty_dir=false&filter_no_tag=false&keyword=solicitation_qwen35_2b_sft_post_render&order=&pn=1&region=all_region&release_operator=&release_status=&rn=10&scope=all&source=&tab=&x-global-detail-tab=i18n&x-resource-account=public&x-bc-region-id=bytedance", "description": "2B GCE 计算图, SG-Central"},
  {"group": "线上资源", "tag": "Maxwell", "title": "2B Factor: solicitation_qwen35_2b_post_render_sft (24577)", "target": "https://bric-sg.tiktok-row.net/maxwell/ns/1311/risk-defence/factors?is_mine=all&keyword=solicitation_qwen35_2b_post_render_sft&pn=1&rn=10&total=1", "description": "Scene 1311, ROW 50% 分流"},
  {"group": "线上资源", "tag": "Dorado",  "title": "Scene1311 每日导出任务 (308673834)", "target": "https://dataleap-sg.tiktok-row.net/dorado/development/node/308673834?project=12345", "description": "09:10 导出并触发 ABox + GPU 聚类"},
  {"group": "线上资源", "tag": "Cron",    "title": "Scene1311 兜底补漏定时任务", "target": "abox cron: scene1311_catchup", "description": "每 2 小时扫描 TOS 待消费日期"},
  {"group": "WebApp",   "title": "zp-bench 审阅台", "target": "https://devbox.tiktok-row.net/bric_tong.zhou1/_a/zp-bench/", "description": "规则命中 / 每日Trend / 冲突簇复核", "children": [
    {"title": "V4.0 多帧三臂对照页 (/v40)", "target": "https://devbox.tiktok-row.net/bric_tong.zhou1/_a/zp-bench/v40", "description": "Arm B vs Arm A vs V3.4 对照"},
    {"title": "多帧时空对抗验证页 (/st9008)", "target": "https://devbox.tiktok-row.net/bric_tong.zhou1/_a/zp-bench/st9008", "description": "双路验证结果"}
  ]},
  {"group": "文档",     "tag": "MD",     "title": "20.36k 纯血三集冲突审计报告 (v6.3)", "target": "/root/workspace/reports/conflict_report_v63.md", "description": "含 Top 15 高优冲突簇明细"},
  {"group": "文档",     "tag": "飞书",   "title": "项目主方案文档", "target": "https://bytedance.my.larkoffice.com/docx/xxxx", "description": "整体架构与评测结论"},
  {"group": "代码与数据", "tag": "数据集", "title": "Goldenset v3.1 (4,200 条)", "target": "/root/workspace/data/goldenset_v31", "description": "最新线上评测基准"},
  {"group": "代码与数据", "tag": "TOS",   "title": "SG LoRA 权重前缀", "target": "tos://bric-feed-frame-extract-v3-sg/...", "description": "4B v5.3 与 2B v6.3 权重"},
  {"group": "代码与数据", "tag": "Repo",  "title": "Serving 服务仓 (bric_feed_cn_issue)", "target": "/root/workspace/bric_feed_cn_issue", "description": "master 分支"}
]
EOF

# 方式 2：增量添加 / 更新（同 target 或同 links 幂等更新；自动识别当前对话 ID，也可用 --conv <id>）
agy-hub resource add "每日导出任务" "https://dataleap-sg.tiktok-row.net/..." --group "线上资源" --tag "Dorado" --note "09:10 触发"
agy-hub resource add "[TCE] post_render渲染服务" --link "ROW=https://..." --link "EU=https://..." --group "线上资源" --tag "线上服务"
agy-hub resource add "评测报告" "/root/workspace/reports/eval.md" --group "文档" --tag "MD"
# 往已有父资源下追加/更新子页面（--parent 可填父条目 id、title 或 target）
agy-hub resource add "V4.0 对照页 (/v40)" "https://devbox.tiktok-row.net/bric_tong.zhou1/_a/zp-bench/v40" --parent "zp-bench 审阅台" --note "三臂对照"

# 查看 / 删除（支持删父条目如 2 或删子条目如 7.1）/ 清空
agy-hub resource list
agy-hub resource remove 7.1
agy-hub resource clear
```

**用户手动改名约定（重要）**：
- 用户可以在 WebApp 右侧 `RESOURCES` 栏直接点击资源右侧的编辑按钮 (`✎`) 重命名资源；改名后的条目会记录 `user_renamed: true`，在 `agy-hub resource list` 中会标注 `[用户改名]`。
- Agent 维护资源时，**始终以 `target`（URL / 绝对路径）而非 `title` 判断是否为同一资源**——看到某个 `target` 的名字变了属于正常的用户自定义，不要误以为原资源丢失而重复添加一条。
- 增量更新或全量 `set` 前，先用 `agy-hub resource list` 查看现有条目并保留用户改过的 `title`（后端在 `save_hub_resources` 也会对同 `target` 的 `[用户改名]` 条目自动兜底保留标题，避免误覆盖）。

## 7. 给用户发手机 / 桌面系统推送通知（`agy-hub notify`）

**通知分工约定（重要）**：
- AGY Hub WebApp 后台**不做**关键词/正则猜测「回复是否完成」，仅在会话**需要人工输入/确认、发生异常、阻塞或报错**时自动兜底发系统提醒。
- 其他所有通知时机均由**用户与 Agent 约定**（如「跑完通知我」「出结论发一条提醒」「长任务结束提醒」），由 Agent 主动执行 `agy-hub notify` 通过 PWA Web Push（APNs / FCM）直达用户手机/桌面系统通知栏；点通知自动跳回对应对话，且手机不挂 VPN 也能收到。

```bash
# 基本用法：标题 + 正文（自动绑定当前对话 ID，点击通知直接打开本对话）
agy-hub notify "评测完成" "SFT v5 全量评测已跑完，AUC 0.967，可查看报告"

# 省略标题：只传正文，自动以当前对话标题作为通知标题
agy-hub notify "Merlin GPU 训练已完成，权重已上传 SG TOS"

# 显式指定点击跳转的目标对话（支持 8 位短 ID）
agy-hub notify "子任务完成" "结果已回传" --conv 0aeec979

# 若用户尚未在手机开启 Web Push，可加 --lark-fallback 降级发飞书私信
agy-hub notify "任务完成" "详细结论见对话" --lark-fallback
```

注意：
- 正文保持精简（一两句话说清结论，不超过 ~120 字），避免在锁屏通知栏被截断。
- 若返回 `{"ok": false, "error": "no_subscriptions"}`，说明用户尚未在 WebApp 顶栏「🔔 铃铛」里开启本机推送，提醒用户点开铃铛授权即可。
- **外部/后台脚本通知自动抄送**：若由脱离会话的后台脚本（`setsid -f` / cron）或其他进程以 `--conv <id>` 替某个对话发通知，AGY Hub 会自动把该通知同步投递给目标对话（唤醒阅读并给出研判），并在 WebApp 消息区以暖橙色「🔔 外部通知」卡片展示；目标对话离线时也会留痕在消息区。如明确不想唤醒目标对话可传 `--no-echo`。

## 8. 更新 `agy-hub`

```bash
agy-hub --update
```
自动拉取最新代码、重新执行 `setup.sh` 并热刷新在线 hub 面板窗口。

## 9. 安全与异常处理

- `target_blocked_on_prompt`：目标停留在权限确认弹窗或非输入态，已拒绝投递，切勿强行 `tmux send-keys`。
- `target_not_agy`：目标 pane 已退回普通 shell，已拒绝投递。
- `self_send_blocked`：默认禁止自发自收。
- 所有投递记录均写入 `~/.agy-hub/messages.jsonl`（可通过 `AGY_HUB_DATA_DIR` 覆盖）便于审计排查。

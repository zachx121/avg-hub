# agy-hub

轻量、零第三方 Python 依赖的 **Antigravity (`agy`) / Codex / Claude Code** 多会话控制台与协作工具集（Python 3.9+ 标准库，`tmux` 驱动后台会话持久化）。

> **新手上手推荐（让你的 Agent 教你用）**
> 完整的功能清单、界面手势、快捷键与协作套路都整理在 **[docs/GUIDE.md](docs/GUIDE.md)**。
> 装好之后，你可以直接让自己的 Agent 阅读 `~/workspace/agy-hub/docs/GUIDE.md`，随时边聊边问它怎么使用各项功能。

---

## 核心能力

1. **AGY Hub WebApp (`agy-hub web`)** — 桌面浏览器与手机 PWA 统一多会话控制台：
   - **三引擎与额度隔离**：统一管理 **AGY（个人额度 / TTADK 与 LLM-Gateway 公司额度单会话隔离）**、**Codex**、**Claude Code**，后台实时同步 `agy models` 与动态 Effort
   - **高效组织与导航**：`Cmd+K` Spotlight 风格全局快搜、`PINNED` 长按拖拽排序/直接拖入置顶、`PROJECTS` 项目分组与跨项目拖拽归属
   - **深度对话交互**：**划词针对性批注**、忙时消息排队与「停止并合并接收」、拖拽/粘贴传图与灯箱缩放、实时 WebSocket 终端 Tab、状态灯区分等待后台子代理 (`waiting_bg`)
   - **右侧 Workspace 面板**：跨引擎、跨 `/compact` 持久保存两级 **Milestones** 与分组多链接 **Resources**（支持网页端原位改名）
   - **双通道系统通知**：手机 PWA Web Push（锁屏直达）+ 桌面原生通知，带前台免打扰与点击直达对应对话
   - **多端节点（Multi-Node）与 Mac 防休眠**：通过纯办公网 HTTP + `ABOX_TOKEN` 一键把 MacBook 接入中心 Hub，选中 Mac 节点时顶栏一键开启 `防休眠 ☕`（`caffeinate` 倒计时与进度条）
2. **终端多会话 TUI (`agy-hub`)** — 基于 `tmux` 分组会话的全屏控制台：
   - 实时展示 Pinned / Working / Completed 列表、自动同步标题、快捷搜索（`Ctrl+F` / `/`）、原地重命名（`r` / `F2`）、一键新建对话（`n` / `Tab`）
3. **跨会话协作 CLI (`agy-hub list / send / new / milestone / resource / notify`)** — 让多个 Agent 对话互相发现、发消息、拉起独立新对话（智囊团）、维护里程碑与资源、给手机/桌面发推送通知。
4. **终端状态栏 (`agy-statusline`)** — 实时展示当前模型、执行模式、Context 占用条（对齐 AGY 512k 有效上限）以及 5h / 1w 额度倒计时：
   ```text
   Gemini 4 Neon (Medium) · auto | Ctx ▓░░░░░░░ 36% (185k/512k) | 5h ░░░░░░ 6% ↺4h49m | 1w ▓░░░░░ 19% ↺6d1h
   ```

---

## 快速安装

依赖：Python 3.9+（无需安装任何第三方 pip 包），推荐安装 `tmux`（`setup.sh` 会自动尝试安装）。

```bash
# 公司内网推荐（GitLab 镜像）
git clone git@code.byted.org:tong.zhou1/agy-hub.git ~/workspace/agy-hub

# 或 GitHub 上游
# git clone https://github.com/zachx121/avg-hub.git ~/workspace/agy-hub

cd ~/workspace/agy-hub
./setup.sh
```

`setup.sh` 会幂等完成以下 5 件事（不会覆盖已有自定义配置）：
1. 安装 `agy-hub`、`agyhub`、`agy-statusline` 到 `~/.local/bin`
2. 安装配套 Agent Skill 到 `~/.agents/skills/agy-hub`（`agy` 与 Claude Code 共用）
3. 自动配置 `agy` 的 `statusLine` 与 Codex 的 `[tui] status_line`
4. 检查并按需自动安装 `tmux`
5. 若检测到 **ABox / wsh** 环境，自动将 `agy-hub` WebApp 卡片注册到 `~/.wsh/apps.yaml`

### 日常更新

```bash
agy-hub --update
```

自动拉取最新代码、重跑 `setup.sh` 并热刷新在线面板。

---

## 快速启动与常用命令

### 1. 打开 WebApp

- **ABox 环境**：跑完 `./setup.sh` 后，直接在 ABox 页面点击 **AGY Hub** 打开（或在终端执行 `wsh new agy-hub`）。
- **本机 Mac / Linux**：
  ```bash
  agy-hub web --port 8765 --cwd ~
  # 浏览器访问 http://127.0.0.1:8765
  ```
  常用参数：`--host`（默认 `0.0.0.0`）、`--port`（默认 `$WSH_PORT` 或 `8765`）、`--cwd`（默认工作目录）。

### 2. 跨会话协作、Workspace 与通知 CLI

安装后配套 Skill 会自动生效，Agent 可直接调用以下命令，你也可以在终端手动执行：

```bash
# 查看在线可通信会话（含跨机器节点）
agy-hub list --json

# 给其他对话发消息（支持 ID 前缀或标题子串; --wake 可唤醒离线对话; --raw 可发 /compact）
agy-hub send <id_or_title> "请同步一下最新进度"
agy-hub send <id_or_title> "/compact" --raw

# 后台拉起一个新的独立对话（engine 支持 agy / codex / claude）
agy-hub new --engine agy --model neon --title "新任务" --cwd ~/workspace "请帮我..."

# 维护右侧 Workspace 里程碑与资源
agy-hub milestone list
agy-hub milestone add "完成初版联调" in_progress
agy-hub resource list
agy-hub resource add "设计文档" "https://..." --group "文档" --tag "飞书"

# 给已授权的手机 / 桌面 PWA 发送系统推送通知
agy-hub notify "评测完成" "全量回测已结束，可查看报告"
```

### 3. 完整功能与交互手册

更多详细用法（`Cmd+K` 快搜、划词批注、长按拖拽排序与置顶、消息排队与打断合并、多端节点与 Mac 防休眠、手机/桌面通知配置、TUI 快捷键与 FAQ），请直接阅读 **[docs/GUIDE.md](docs/GUIDE.md)**。

---

## 数据与隐私

- 本仓库仅包含代码与文档，不含任何个人账号、密钥或会话数据。
- 所有运行期数据（消息审计日志、里程碑、资源、VAPID 推送密钥、节点令牌等）均保存在各自机器的 `~/.agy-hub/`（可通过环境变量 `AGY_HUB_DATA_DIR` 覆盖）。

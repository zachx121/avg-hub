# agy-hub

轻量、零第三方 Python 依赖的 **Antigravity (`agy`) / Codex / Claude Code** 多会话控制台与协作工具集（Python 3.9+ 标准库，`tmux` 驱动后台会话持久化）。

核心能力：

1. **AGY Hub WebApp (`agy-hub web`)** — 浏览器多会话控制台（支持 ABox 一键托管与本地启动）：
   - 统一查看与操控 **AGY / Codex / Claude Code** 对话，支持结构化对话流、内嵌图片查看与 WebSocket 实时终端
   - 右侧 **Workspace 面板**：跨引擎、跨 `/compact` 持久保存项目 **Milestones（两级里程碑）** 与 **Resources（分组资源入口）**
   - **PWA 系统推送通知**：支持手机 / 桌面锁屏直达提醒，点击通知直接跳回对应对话
   - **多端节点（Multi-Node）**：支持将 Mac 等其他机器作为远程节点接入中心 Hub，跨机器查看、发消息与拉起新对话
2. **终端多会话 TUI (`agy-hub`)** — 基于 `tmux` 分组会话的全屏控制台：
   - 实时展示 Working / Completed 列表、自动同步最新标题、多终端窗口独立操作
   - 支持快捷搜索（`Ctrl+F` / `/`）、原地重命名（`r` / `F2`）、一键新建对话（`n` / `Tab`）
3. **跨会话协作 CLI (`agy-hub list / send / new / milestone / resource / notify`)** — 让多个 Agent 对话互相发现、发消息、拉起独立新对话、维护里程碑与资源、给用户发推送通知。
4. **状态栏 (`agy-statusline`)** — 展示当前模型、执行模式、Context 占用条以及 5h / 1w 额度倒计时：
   ```text
   Gemini 4 Neon (Medium) · auto | Ctx ▓░░░░░░░ 17% (180k/1.0M) | 5h ░░░░░░ 6% ↺4h49m | 1w ▓░░░░░ 19% ↺6d1h
   ```

---

## 快速安装

依赖：Python 3.9+（无需安装任何第三方 pip 包），推荐安装 `tmux`（`setup.sh` 会自动尝试安装）。

```bash
git clone https://github.com/zachx121/avg-hub.git ~/workspace/agy-hub
cd ~/workspace/agy-hub
./setup.sh
```

`setup.sh` 会幂等完成以下 5 件事（不会覆盖你已有的自定义配置）：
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

## 使用说明

### 1. AGY Hub WebApp

- **ABox 环境**：跑完 `./setup.sh` 后，直接在 ABox 页面点击 **AGY Hub** 打开（或在终端执行 `wsh new agy-hub` 启动）。
- **本机 / 普通 Linux / Mac**：
  ```bash
  agy-hub web --port 8765 --cwd ~
  # 然后浏览器访问 http://127.0.0.1:8765
  ```
  常用参数：`--host`（默认 `0.0.0.0`）、`--port`（默认 `$WSH_PORT` 或 `8765`）、`--cwd`（默认工作目录）。

### 2. 终端 TUI (`agy-hub`)

```bash
agy-hub                   # 启动全屏 TUI (tmux 分组会话托管)
agy-hub --list            # 打印 Pinned / Working / Completed 摘要并退出
agy-hub --all-workspaces  # 显示所有工作区的对话
agy-hub --no-tmux         # 不使用 tmux, 前台直接运行
```

常用快捷键：

| 按键 | 功能 |
| :--- | :--- |
| Up / Down 或 j / k | 上下切换对话 |
| Enter / Right / l | 进入或切换到选中对话 |
| Left (空输入框) / F12 / Ctrl-b h | 从对话内返回 agy-hub |
| n / Tab | 在底部输入框新建对话 |
| Ctrl+F / / | 按标题搜索 (all:前缀支持全文搜) |
| r / F2 | 重命名选中对话 |
| w / a | 切换当前目录筛选 / 归档对话 |
| x | 关闭后台 tmux 窗口 (保留对话历史) |
| q / Ctrl+C | 退出到 shell (后台对话继续运行) |
| Q | 退出 hub TUI 进程 |

### 3. 跨会话协作、Workspace 与通知 CLI

安装后配套 Skill 会自动生效，Agent 可直接调用以下命令，你也可以在终端手动执行：

```bash
# 查看在线可通信会话
agy-hub list --json

# 给其他对话发消息 (支持 ID 前缀或标题子串; --wake 可自动唤醒离线对话)
agy-hub send <id_or_title> "请同步一下最新进度"
agy-hub send <id_or_title> "/compact" --raw

# 后台拉起一个新的独立对话 (engine 支持 agy / codex / claude)
agy-hub new --engine agy --model neon --title "新任务" --cwd ~/workspace "请帮我..."

# 维护右侧 Workspace 里程碑与资源
agy-hub milestone list
agy-hub milestone add "完成初版联调" in_progress
agy-hub resource list
agy-hub resource add "设计文档" "https://..." --group "文档" --tag "飞书"

# 给已授权的手机 / 桌面 PWA 发送系统推送通知
agy-hub notify "评测完成" "全量回测已结束，可查看报告"
```

### 4. PWA 推送通知与多端节点

- **开启手机 / 桌面推送**：在 WebApp 顶栏点击铃铛图标授权通知（首次使用会自动在本机 `~/.agy-hub/` 生成独立的 VAPID 密钥，互不共享）。iOS 需先通过 Safari「添加到主屏幕」以 PWA 方式打开再开启通知。
- **接入其他机器（如 Mac）**：在中心 Hub WebApp 的「设置 -> 多端节点」生成一键安装命令，在目标机器执行即可接入；跨机器会话 ID 自动带 `<节点名>:` 前缀（如 `mac:3f9a12c0`）。

### 5. 状态栏 (`agy-statusline`)

`setup.sh` 已自动配置 `agy` 状态栏。如需手动开启或恢复默认，在任意 `agy` 对话内执行：

```text
/statusline ~/.local/bin/agy-statusline
/statusline reset
```

---

## 数据与隐私

- 本仓库仅包含代码与静态前端资源，不含任何个人账号、密钥或会话数据。
- 所有运行期数据（消息审计日志、里程碑、资源、VAPID 推送密钥、节点令牌等）均保存在各自机器的 `~/.agy-hub/`（可通过环境变量 `AGY_HUB_DATA_DIR` 覆盖）。
